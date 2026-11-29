"""One dispatch round (DESIGN.md §8): preflight, launch agy, parse its stream, snapshot, check,
verify, record. Claude runs it as a background command; it blocks until the round is recorded."""
from __future__ import annotations

import contextlib
import os
import subprocess
import sys
import time
import traceback
from pathlib import Path

from . import (__version__, agent, autoaccept, canary, gitops, guards, history, innerloop, lessons, lifecycle, proc,
               render, reqmap, review, rounds, selfreview, store, tools, verify)
from .errors import ConfigError, Refused
from .state import Room, transition

SCHEMA_PATH = store.TOOL_HOME / "templates" / "result.schema.json"
PREAMBLE_PATH = store.TOOL_HOME / "prompts" / "gemini-preamble.md"


def dispatch(room: Room, tid: str) -> list[str]:
    with lifecycle.locked(room, f"dispatch {tid}"):
        ctx = _prepare(room, tid)
        lines = _run_round(room, ctx)
    return lines + autoaccept.after_round(room, tid, ctx["n"])


def _prepare(room: Room, tid: str) -> dict:
    cfg, repo = room.config, room.repo
    if room.paused is not None:
        raise Refused("room is paused" + (f": {room.paused}" if room.paused else "") + " (run `unpause`)")
    task = room.load_task(tid)
    open_task = room.load_state().get("open_task")
    if open_task not in (None, tid):
        raise Refused(f"task {open_task} is open; accept or reject it first")
    if task["status"] not in ("DRAFT", "REWORK_READY"):
        raise Refused(f"{tid} is {task['status']}; dispatch needs DRAFT or REWORK_READY")
    meta, body = room.task_meta(tid)
    n = task["rounds"] + 1
    max_rounds = meta.get("max_rounds", cfg["policy"]["max_rounds"])
    if n > max_rounds and task.get("round_cap_override", 0) < n:
        raise Refused(f"{tid} reached its {max_rounds}-round cap (see `rework --override-cap`)")

    if not repo.is_dir() or not gitops.is_repo(repo):
        raise ConfigError(f"repo is not a git repository: {repo}")
    if not Path(cfg["agent"]["command"]).exists():
        raise ConfigError(f"agent command not found: {cfg['agent']['command']}")
    version = agent.agent_version(cfg["agent"])
    notices = []
    tested = cfg["agent"]["tested_version"]
    if tested and version != tested:
        notices.append(f"AGENT_VERSION_CHANGED ({version}; tested {tested})")
    if proc.antigravity_ide_running():
        notices.append("ANTIGRAVITY_IDE_RUNNING")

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

    verify_cmds = meta["verify"] if "verify" in meta else list(cfg["verify"]["default_commands"])
    model = cfg["agent"]["permission_model"]
    settings = agent.build_settings(store.read_text(room.dir / cfg["agent"]["settings_file"]), repo,
                                    verify_cmds, meta.get("extra_allow", []), model)
    rdir = room.round_dir(tid, n)
    feedback = previous = None
    if n > 1:
        fb = rdir / "feedback.md"
        feedback = store.read_text(fb) if fb.exists() else ""
        if not feedback.strip() or feedback.strip() == store.read_text(lifecycle.FEEDBACK_TEMPLATE).strip():
            raise Refused(f"write the feedback in {fb} before dispatching round {n}")
        previous = _previous_summary(room, tid, n - 1)
    known_pitfalls = lessons.read(room.dir)
    context_files = agent.read_context_files(repo, cfg["agent"]["context_files"])
    req_ids = reqmap.requirement_ids(body)
    continuation = task.get("continuation") if (task.get("continuation") or {}).get("round") == n else None
    prompt = agent.build_prompt(store.read_text(PREAMBLE_PATH), tid, n, branch, meta, body, verify_cmds,
                                settings["permissions"]["allow"], feedback, previous, model,
                                fan_out=cfg["agent"]["fan_out"], continuation=continuation,
                                lessons=known_pitfalls, requirement_ids=req_ids,
                                denied_tools=cfg["agent"]["denied_tools"],
                                context_files=context_files)
    limit = cfg["agent"]["max_prompt_chars"]
    if len(prompt) > limit:
        raise Refused(f"the prompt is {len(prompt)} characters; the limit is {limit}. "
                      "Shorten the task or point to repo files instead of pasting them")
    model_source = "task" if meta.get("model") else ("room" if cfg["agent"]["model"] else "default")
    return {"task": task, "meta": meta, "n": n, "branch": branch, "base_branch": base_branch,
            "continuation": continuation, "lessons": known_pitfalls, "requirement_ids": req_ids,
            "conversation": continuation["conversation_id"] if continuation else None,
            "model": meta.get("model") or cfg["agent"]["model"], "model_source": model_source,
            "effort": meta.get("effort") or cfg["agent"]["effort"],
            "verify_cmds": verify_cmds, "settings": settings, "prompt": prompt, "rdir": rdir,
            "timeout_min": meta.get("timeout_minutes", cfg["agent"]["timeout_minutes"]),
            "version": version, "notices": notices}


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
    changed = [f["path"] for f in gitops.changed_files(repo, base_sha)] if base_sha else []
    checked = reqmap.check(req_ids, data.get("requirement_map"), changed, added)
    return checked, bool(checked["gaps"])


def _elided_warning(repo: Path, base_sha: str | None, head_now: str) -> str | None:
    if not base_sha:
        return None
    try:
        diff_text = gitops.run(repo, "diff", "-M", base_sha, head_now).stdout
        elided = review.elided_lines(diff_text)
        if elided:
            entries = [f"{f}:{line}" for f, line, _ in elided[:10]]
            return f"ELIDED_CODE ({', '.join(entries)})"
    except gitops.GitError:
        pass
    return None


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
    room_results = []
    if eligible and room_run == "after_round" and c["verify_cmds"]:
        room_results = verify.run_room(c["verify_cmds"], repo, cfg["verify"]["timeout_minutes"], rdir,
                                       rerun_failed=cfg["verify"]["rerun_failed"])
    verify_part = verify.combine(c["verify_cmds"], evidence, room_results, eligible, room_run)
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
        task["base_sha"] = gitops.rev(repo, c["base_branch"])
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
    while True:
        minutes = c["timeout_min"] if not attempts else max(1.0, round((deadline - time.monotonic()) / 60, 1))
        argv = agent.build_argv({**acfg, "model": model, "effort": effort}, prompt, SCHEMA_PATH, settings_path,
                                minutes, conversation)
        exit_code, timed_out = _attempt(room, tid, n, argv, env, out_path, err_path, marker, deadline, watch)
        out_text = out_path.read_bytes().decode("utf-8", "replace")
        parsed = agent.parse_stream(out_text, repo)
        stderr_text = err_path.read_bytes().decode("utf-8", "replace")
        attempt_streams.append(out_text)
        attempt_stderrs.append(stderr_text)
        attempt_results.append(parsed.get("result"))
        quota = agent.quota_exhausted(parsed, stderr_text, exit_code)
        attempts.append({"model": model or None, "effort": effort or None, "exit_code": exit_code,
                         "timed_out": timed_out, "quota_exhausted": quota,
                         "conversation_id": parsed["conversation_id"], "files_written": parsed["files_written"]})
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
    elif exit_code != 0:
        run_status = "CRASHED"
    elif parsed["aborted_on"]:
        run_status = "ABORTED_PERMISSION"
    else:
        run_status = "COMPLETED"

    warnings: list[str] = []
    notices = list(c["notices"])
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
    agent_status = data.get("status") if data else None

    git_part = rounds.capture(room, task, n, head_before, c["meta"].get("allowed_paths") or [],
                              c["meta"]["title"], run_status)
    warnings += git_part["warnings"]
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
    if cfg["verify"]["inner_loop"] and c["verify_cmds"]:
        last_conv = envelope.get("conversation_id") or parsed["conversation_id"] or conversation

        def launch(fix_prompt, conv, minutes, out_p, err_p):
            argv = agent.build_argv({**acfg, "model": model, "effort": effort}, fix_prompt, SCHEMA_PATH,
                                    settings_path, minutes, conv)
            return _attempt(room, tid, n, argv, env, out_p, err_p, marker,
                            time.monotonic() + minutes * 60 + min(90.0, 15.0 * minutes))

        inner, last = innerloop.run(room, c, launch, last_conv, warnings, eligible, canary_value=canary_value)
        if last:  # the round's answer and evidence are now the last fix iteration's
            parsed, res = last["parsed"], last["res"]
            envelope = parsed["result"] or {}
            data = res["data"] if res["status"] == "VALID" else None
            agent_status = data.get("status") if data else None
            mismatches = verify.claim_mismatches(data.get("commands_run", []) if data else [], parsed["commands"])
            warnings += [w for w in last["warnings"] + rounds.refresh(room, task, head_before,
                         c["meta"].get("allowed_paths") or [], git_part) if w not in warnings]
            eligible = eligible and agent_status == "DONE"
        if inner.get("final", {}).get("status") == "FAILED" and inner.get("mode") != "shadow":
            warnings.append("CONTAINER_VERIFY_FAILED")
        if marker.exists() and inner.get("stopped_because") == "stopped":
            stop_reason = store.read_text(marker).strip() or "stop requested"
            marker.unlink()
    tools_part = tools.report((parsed["init"] or {}).get("tools") or [], parsed["tools_used"],
                              acfg["denied_tools"], "active")
    if [x for x in tools_part["used_denied"] if x not in agent.FAN_OUT_TOOLS]:  # fan-out has its own warning
        warnings.append("DENIED_TOOL_USED")
    req_map, has_req_gaps = _check_req_map(repo, task, c["requirement_ids"], data)
    if has_req_gaps:
        warnings.append("REQUIREMENT_MAP_GAPS")
    head_now = gitops.rev(repo)
    elided_warn = _elided_warning(repo, base_sha, head_now)
    if elided_warn:
        warnings.append(elided_warn)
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
    if not c["verify_cmds"]:
        warnings.append("VERIFY_SKIPPED")
    if verify_part.get("failure_classes", {}).get("flaky"):
        warnings.append("FLAKY_VERIFY")
    ready = (run_status == "COMPLETED" and res["status"] == "VALID" and agent_status == "DONE"
             and git_part["git"]["snapshot"] in ("COMMITTED", "NO_CHANGES")
             and verify_part["status"] in ("PASSED", "AWAITING_ROOM_RUN") and not warnings)

    # Candidate lessons are recorded only. The manager confirms each one with `lesson add`; nothing is
    # written to LESSONS.md automatically (a bad line would reach every later prompt).
    candidates = [cand[:300] for cand in lessons.find_candidates(room, tid, n, {"verify": verify_part, "inner_loop": inner})]

    run = {
        "schema": 1, "task_id": tid, "round": n, "room_version": __version__, "title": c["meta"]["title"],
        "base_branch": c["base_branch"], "started_at": started_at, "ended_at": store.now_iso(),
        "duration_s": duration,
        "agent": {
            "command": acfg["command"], "version": c["version"],
            "version_matches_tested": not acfg["tested_version"] or c["version"] == acfg["tested_version"],
            "mode": acfg["mode"], "sandbox": acfg["sandbox"], "permission_model": acfg["permission_model"],
            "model": model or None, "effort": effort or None,
            "model_requested": c["model"] or None, "model_source": c["model_source"],
            "model_fallback": fallback, "attempts": attempts,
            "exit_code": exit_code, "conversation_id": envelope.get("conversation_id") or parsed["conversation_id"],
            "status": envelope.get("status"), "error": envelope.get("error"),
            "denied_actions": parsed["denied_actions"], "usage": envelope.get("usage"), "stop_reason": stop_reason,
            "slash_commands": acfg["slash_commands"], "fan_out_allowed": acfg["fan_out"],
        },
        "run_status": run_status, "result_status": res["status"], "result_problems": res["problems"],
        "agent_status": agent_status,
        "activity": {"commands": parsed["commands"], "files_written": parsed["files_written"],
                     "refused": parsed["refused"], "aborted_on": parsed["aborted_on"],
                     "fan_out": parsed["fan_out"]},
        "git": git_part["git"], "checks": git_part["checks"], "guards": guard_findings, "verify": verify_part,
        "canary": canary_meta,
        "claim_mismatches": mismatches, "warnings": warnings, "notices": notices,
        "continuation": c["continuation"], "inner_loop": inner, "lessons_count": len(c["lessons"]),
        "lessons": {"candidates": candidates},
        "requirement_map": req_map, "tools": tools_part,
        "stuck_watch": {k: watch[k] for k in ("median_s", "samples", "threshold_s", "flagged_at_s")},
        "result_summary": (data or {}).get("summary", ""),
        "open_issues_count": len((data or {}).get("open_issues", [])),
        "questions_count": len((data or {}).get("questions", [])),
        "verdict_hint": "READY_FOR_REVIEW" if ready else "NEEDS_ATTENTION",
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
        warnings[:] = [w for w in warnings if w not in ("REQUIREMENT_MAP_GAPS", "FLAKY_VERIFY")
                       and w not in guards.WARNING_GUARDS
                       and not w.startswith("ELIDED_CODE")]
        notices[:] = [x for x in notices if x not in guards.NOTICE_GUARDS]
        req_map, has_req_gaps = _check_req_map(repo, task, c["requirement_ids"], data)
        if has_req_gaps:
            warnings.append("REQUIREMENT_MAP_GAPS")
        head_after_sr = gitops.rev(repo)
        elided_warn = _elided_warning(repo, base_sha, head_after_sr)
        if elided_warn:
            warnings.append(elided_warn)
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
    if review_pass is not None and not any(w.startswith("CANARY_TOUCHED") for w in warnings):
        sr_out_path = rdir / "self-review" / "agy-stdout.jsonl"
        sr_err_path = rdir / "self-review" / "agy-stderr.log"
        sr_out = sr_out_path.read_bytes().decode("utf-8", "replace") if sr_out_path.exists() else ""
        sr_err = sr_err_path.read_bytes().decode("utf-8", "replace") if sr_err_path.exists() else ""
        sr_parsed = agent.parse_stream(sr_out, repo)
        sr_canary = canary.scan_round(
            canary_value, repo, base_sha, gitops.rev(repo), git_part["git"]["snapshot"],
            [sr_out], [sr_err], [sr_parsed.get("result")],
        )
        if sr_canary:
            warnings.append(sr_canary)
    if sr_committed or warnings != warnings_before_sr:
        ready = (run_status == "COMPLETED" and res["status"] == "VALID" and agent_status == "DONE"
                 and git_part["git"]["snapshot"] in ("COMMITTED", "NO_CHANGES")
                 and verify_part["status"] in ("PASSED", "AWAITING_ROOM_RUN") and not warnings)
        run["git"] = git_part["git"]
        run["checks"] = git_part["checks"]
        run["verdict_hint"] = "READY_FOR_REVIEW" if ready else "NEEDS_ATTENTION"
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


def _attempt(room: Room, tid: str, n: int, argv: list[str], env: dict, out_path: Path, err_path: Path,
             marker: Path, deadline: float, watch: dict | None = None) -> tuple[int, bool]:
    """Run agy once; returns (exit code, timed out). A stop request or the deadline kills its tree.
    With `watch`, a round running past the room's usual time is flagged once as likely stuck (never killed)."""
    timed_out = False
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
                    proc.kill_tree(p.pid)
                    break
                if time.monotonic() > deadline:
                    timed_out = True
                    proc.kill_tree(p.pid)
                    break
                if watch and watch.get("threshold_s") and watch.get("flagged_at_s") is None:
                    elapsed = time.monotonic() - watch["t0"]
                    if elapsed > watch["threshold_s"]:
                        _flag_likely_stuck(room, tid, n, watch, elapsed)
                time.sleep(0.5)
            exit_code = p.wait()
        finally:
            if p.poll() is None:
                proc.kill_tree(p.pid)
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
