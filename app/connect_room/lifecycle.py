"""Lifecycle commands: new, rework, accept, reject, stop, pause, manual verify, and recovery."""
from __future__ import annotations

import contextlib
import time
from pathlib import Path

from . import (__version__, agent, checks, classify, config, gitops, guards, lock, proc, queue, redcheck, render,
               review, rounds, store, verify)
from .config import toml_str
from .errors import ConfigError, Refused, UsageError
from .state import Room, transition

TASK_TEMPLATE = store.TOOL_HOME / "templates" / "task.md"
FEEDBACK_TEMPLATE = store.TOOL_HOME / "templates" / "feedback.md"
STOP_MARKER = "STOP_REQUESTED"


def locked(room: Room, command: str):
    return lock.locked(room.dir, command, on_stale=lambda holder: recover(room, holder))


def _fmt_number(value: float) -> str:
    return str(int(value)) if float(value).is_integer() else str(value)


def new_task(room: Room, title: str) -> tuple[str, Path]:
    title = title.strip()
    if not title:
        raise UsageError("the title must not be empty")
    with locked(room, "new"):
        st = room.load_state()
        number = st["next_task_number"]
        tid = f"T-{number:04d}"
        st["next_task_number"] = number + 1
        room.save_state(st)
        tdir = room.task_dir(tid)
        tdir.mkdir(parents=True, exist_ok=False)
        text = (store.read_text(TASK_TEMPLATE).replace("@@TITLE@@", toml_str(title))
                .replace("@@TIMEOUT@@", _fmt_number(room.config["agent"]["timeout_minutes"])))
        store.atomic_write_text(tdir / "task.md", text)
        room.save_task({
            "schema": 1, "id": tid, "title": title, "status": "DRAFT", "rounds": 0, "branch": None,
            "base_sha": None, "created_at": store.now_iso(), "last_conversation_id": None,
            "history": [{"ts": store.now_iso(), "status": "DRAFT", "note": "created"}],
        })
        room.event("task_created", tid, title=title)
    return tid, tdir / "task.md"


CONTINUABLE = ("TIMED_OUT", "INTERRUPTED")


def is_empty_round(run: dict | None) -> bool:
    """True when a round should not consume the round cap or require rework feedback:
    AUTH_REQUIRED, or no executor activity, no git changes, and no valid agent result."""
    if not isinstance(run, dict):
        return False
    if run.get("run_status") in ("AUTH_REQUIRED", "CONFIG_ERROR"):
        return True
    if run.get("agent_status") is not None or run.get("result_status") == "VALID":
        return False
    act = run.get("activity")
    if isinstance(act, dict) and any(act.get(k) for k in ("commands", "files_written", "refused", "aborted_on", "fan_out")):
        return False
    git = run.get("git")
    if isinstance(git, dict):
        if git.get("files"):
            return False
        if git.get("snapshot") not in (None, "NO_CHANGES"):
            return False
        hb, ha = git.get("head_before"), git.get("head_after_agent")
        if hb and ha and hb != ha:
            return False
    return True


def used_rounds(room: Room, task: dict) -> int:
    """Count rounds that consumed the task's round cap (excludes AUTH_REQUIRED and empty rounds)."""
    tid = task["id"]
    total = int(task.get("rounds") or 0)
    used = 0
    for r_no in range(1, total + 1):
        run = store.read_json(room.round_dir(tid, r_no) / "run.json", default=None)
        if not is_empty_round(run) and not is_answer_round(run):
            used += 1
    return used


def is_answer_round(run: dict | None) -> bool:
    """True for a round that only continues a conversation after the manager answered the executor's questions."""
    return isinstance(run, dict) and (run.get("continuation") or {}).get("kind") == "answer"


def question_rounds(room: Room, task: dict) -> int:
    """How many rounds of this task ended with the executor asking questions (NEEDS_INPUT)."""
    tid, count = task["id"], 0
    for r_no in range(1, int(task.get("rounds") or 0) + 1):
        run = store.read_json(room.round_dir(tid, r_no) / "run.json", default=None)
        if isinstance(run, dict) and run.get("agent_status") == "NEEDS_INPUT":
            count += 1
    return count


def answer(room: Room, tid: str, text: str) -> Path:
    """Record the manager's answer to the executor's questions and prepare the next round as a continuation
    of the same conversation. It does not count against the round cap."""
    if not text.strip():
        raise UsageError("the answer must not be empty")
    with locked(room, f"answer {tid}"):
        task = room.load_task(tid)
        if task["status"] != "AWAITING_REVIEW":
            raise Refused(f"{tid} is {task['status']}; answer needs AWAITING_REVIEW")
        n = task["rounds"]
        prev = store.read_json(room.round_dir(tid, n) / "run.json", default={}) or {}
        if prev.get("agent_status") != "NEEDS_INPUT" or prev.get("verdict_hint") != "NEEDS_ANSWER":
            raise Refused(f"round {n} of {tid} did not end with questions (NEEDS_INPUT); use rework instead")
        conversation = (prev.get("agent") or {}).get("conversation_id") or task.get("last_conversation_id")
        if not conversation:
            raise Refused(f"round {n} recorded no executor conversation to continue; use a plain rework")
        nxt = n + 1
        rdir = room.round_dir(tid, nxt)
        rdir.mkdir(parents=True, exist_ok=True)
        store.atomic_write_text(rdir / "answers.md", text.strip() + "\n")
        task["continuation"] = {"of_round": n, "conversation_id": conversation, "reason": "NEEDS_INPUT",
                                "kind": "answer", "round": nxt}
        transition(task, "REWORK_READY", f"round {nxt} prepared (answers the questions of round {n})")
        room.save_task(task)
        room.event("answer_recorded", tid, nxt, of_round=n)
    return rdir / "answers.md"


def continuation_feedback(run_status: str, of_round: int) -> str:
    return (f"Continue from where round {of_round} stopped ({run_status}). Your partial work is in the working "
            "tree. Finish the task, then run the verification commands and return the result.\n")


def rework_evidence(room: Room, tid: str, n: int) -> str | None:
    """Evidence from round N (verify failures and warnings) or None if nothing failed."""
    prev_rdir = room.round_dir(tid, n)
    run = store.read_json(prev_rdir / "run.json", default={}) or {}
    manual = sorted(prev_rdir.glob("verify-manual-*.json"), key=lambda p: int(p.stem.rsplit("-", 1)[-1]))
    vrec = store.read_json(manual[-1], default={}) or {} if manual else (run.get("verify") or {})
    commands = vrec.get("commands") or []
    failing = []
    for c in commands:
        if c.get("failure_class") == "flaky":
            continue
        if c.get("timed_out"):
            failing.append(c)
        elif c.get("room_exit_code") not in (0, None):
            failing.append(c)
        elif c.get("agent_exit_code") not in (0, None):
            failing.append(c)
        elif c.get("failure_class") in ("code", "environment", "timeout"):
            failing.append(c)
    if not failing:
        return None

    lines = [f"## Evidence from round {n} (generated)", ""]
    budget = 60
    for c in failing:
        cmd = c.get("command") or ""
        log_name = c.get("log")
        log_text = ""
        if log_name:
            log_path = prev_rdir / log_name
            if log_path.exists():
                log_text = log_path.read_bytes().decode("utf-8", "replace")
        if not log_text and c.get("failure_evidence"):
            log_text = str(c["failure_evidence"])

        fclass = c.get("failure_class")
        if not fclass:
            if c.get("timed_out"):
                fclass = "timeout"
            elif c.get("room_exit_code") in classify._ENV_EXIT_CODES:
                fclass = "environment"
            else:
                fclass = classify.classify(c.get("room_exit_code") or c.get("agent_exit_code"),
                                           bool(c.get("timed_out")), log_text)["class"] or "code"

        if budget > 0:
            excerpt = classify.failure_excerpt(log_text, max_lines=budget)
            if not excerpt.strip():
                excerpt = c.get("failure_evidence") or "(no output)"
            ex_lines = excerpt.splitlines()
            budget -= len(ex_lines)
        else:
            excerpt = "... (trimmed)"

        lines += [f"### `{cmd}` ({fclass})", "", "```text", excerpt.replace("```", "'''"), "```", ""]

    warnings = run.get("warnings") or []
    lines += ["### Warnings", ""]
    if warnings:
        lines += [f"- {w}" for w in warnings]
    else:
        lines.append("- none")
    return "\n".join(lines).rstrip() + "\n"


def rework_feedback(room: Room, tid: str, n: int) -> str:
    """Initial feedback for rework: empty Manager notes, plus evidence if verify failed."""
    evidence = rework_evidence(room, tid, n)
    if not evidence:
        return store.read_text(FEEDBACK_TEMPLATE)
    template = store.read_text(FEEDBACK_TEMPLATE).rstrip()
    return f"{template}\n\n{evidence}"


def refresh_models(room: Room) -> list[str]:
    """Run `agy models` and cache the list, with a timestamp, in the room state."""
    models = agent.list_models(room.config["agent"])
    with locked(room, "models"):
        st = room.load_state()
        st["models"] = {"list": models, "at": store.now_iso()}
        room.save_state(st)
    room.event("models_refreshed", count=len(models))
    return models


def cached_models(room: Room) -> list[str]:
    cache = room.load_state().get("models")
    items = cache.get("list") if isinstance(cache, dict) else None
    return [m for m in items if isinstance(m, str)] if isinstance(items, list) else []


def ladder_step(ladder: list[str], available: list[str], current: str) -> str | None:
    """The first ladder model above `current` that `agy models` lists, or None at the top."""
    above = ladder[ladder.index(current) + 1:] if current in ladder else ladder
    return next((m for m in above if m in available), None)


def _failure_reason(run: dict) -> str | None:
    if run.get("run_status") == "TIMED_OUT":
        return "TIMEOUT"
    if run.get("agent_status") in ("FAILED", "BLOCKED"):
        return run["agent_status"]
    if (run.get("verify") or {}).get("status") == "FAILED":
        return "VERIFY_FAILED"
    return None


def _ladder_for_rework(room: Room, task: dict, prev: dict, nxt: int) -> dict | None:
    """The ladder step the next round takes after a failed round, or None (ladder off, round fine, no model above)."""
    ladder = room.config["agent"]["ladder"]
    reason = _failure_reason(prev)
    if not ladder or reason is None:
        return None
    available = cached_models(room)
    agent_part = prev.get("agent") or {}
    current = agent_part.get("model") or agent_part.get("model_requested") or ""
    target = ladder_step(ladder, available, current)
    if target is None or target == current:
        return None
    return {"from": current or None, "to": target, "reason": reason, "round": nxt}


def rework(room: Room, tid: str, override_reason: str | None = None, cont: bool = False,
           same_model: bool = False) -> Path:
    with locked(room, f"rework {tid}"):
        task = room.load_task(tid)
        if task["status"] != "AWAITING_REVIEW":
            raise Refused(f"{tid} is {task['status']}; rework needs AWAITING_REVIEW")
        continuation = None
        if cont:
            n = task["rounds"]
            prev = store.read_json(room.round_dir(tid, n) / "run.json", default={}) or {}
            status = prev.get("run_status")
            if status not in CONTINUABLE:
                raise Refused(f"round {n} of {tid} is {status}; --continue needs a "
                              f"{' or '.join(CONTINUABLE)} round (use a plain rework)")
            conversation = (prev.get("agent") or {}).get("conversation_id") or task.get("last_conversation_id")
            if not conversation:
                raise Refused(f"round {n} recorded no executor conversation to continue; use a plain rework")
            continuation = {"of_round": n, "conversation_id": conversation, "reason": status}
        meta, _ = room.task_meta(tid)
        max_rounds = meta.get("max_rounds", room.config["policy"]["max_rounds"])
        nxt = task["rounds"] + 1
        used = used_rounds(room, task)
        if used + 1 > max_rounds and task.get("round_cap_override", 0) < used + 1:
            if not override_reason:
                raise Refused(f"{tid} has used {used} of {max_rounds} rounds; "
                              "escalate, take it over, or use --override-cap \"<reason>\"")
            task["round_cap_override"] = used + 1
            room.event("cap_override", tid, nxt, reason=override_reason)
        rdir = room.round_dir(tid, nxt)
        rdir.mkdir(parents=True, exist_ok=True)
        feedback = rdir / "feedback.md"
        if continuation:
            continuation["round"] = nxt
            if not feedback.exists():
                store.atomic_write_text(feedback, continuation_feedback(continuation["reason"], nxt - 1))
        elif not feedback.exists():
            store.atomic_write_text(feedback, rework_feedback(room, tid, task["rounds"]))
        task["continuation"] = continuation
        prev_run = store.read_json(room.round_dir(tid, task["rounds"]) / "run.json", default={}) or {}
        step = None if same_model else _ladder_for_rework(room, task, prev_run, nxt)
        task["ladder"] = step
        if step:
            room.event("model_ladder", tid, nxt, **{k: step[k] for k in ("from", "to", "reason")})
        note = (f"round {nxt} prepared" + (" (continues the same conversation)" if continuation else "")
                + (f" (cap override: {override_reason})" if override_reason else ""))
        transition(task, "REWORK_READY", note)
        room.save_task(task)
        room.event("rework_ready", tid, nxt, **({"continuation": continuation} if continuation else {}))
    return feedback


def _verify_cmds(room: Room, tid: str) -> list[str]:
    meta, _ = room.task_meta(tid)
    return config.verify_commands(room.config, meta)


def _acceptance_cmds(room: Room, tid: str) -> list[str]:
    meta, _ = room.task_meta(tid)
    return config.acceptance_commands(meta)


def _refuse_locked_changes(room: Room, task: dict, what: str) -> None:
    """accept and verify refuse while a locked file differs from its state at the task's base commit."""
    meta, _ = room.task_meta(task["id"])
    changed = guards.locked_file_warnings(room.repo, task.get("base_sha"), "HEAD", meta.get("locked") or [])
    if changed:
        raise Refused(f"{what} refused: " + "; ".join(changed) + ". The executor must not change manager tests; "
                      "restore them (or reject / rework the task)")


def passing_verification(room: Room, task: dict, head: str) -> str | None:
    """Where a passing verification of exactly `head` (on a clean tree) is recorded, or None."""
    rdir = room.round_dir(task["id"], task["rounds"])
    manual = sorted(rdir.glob("verify-manual-*.json"), key=lambda p: int(p.stem.rsplit("-", 1)[-1]))
    for path in reversed(manual):
        rec = store.read_json(path, default={}) or {}
        if rec.get("head") == head and rec.get("tree_clean") and rec.get("status") == "PASSED":
            return path.name
    run = store.read_json(rdir / "run.json", default={}) or {}
    v = run.get("verify") or {}
    if v.get("head") == head and v.get("status") == "PASSED":
        return f"run.json ({v.get('source')})"
    return None


def accept(room: Room, tid: str, message: str, skip_gate_reason: str | None = None,
           accepted_by: str | None = None, auto_accept_reasons: list[str] | None = None) -> list[str]:
    if not message.strip():
        raise UsageError("accept needs -m \"<commit message>\"")
    with locked(room, f"accept {tid}"):
        task = room.load_task(tid)
        if task["status"] != "AWAITING_REVIEW":
            raise Refused(f"{tid} is {task['status']}; accept needs AWAITING_REVIEW")
        repo, base, branch = room.repo, room.config["project"]["base_branch"], task.get("branch")
        if not branch or not task.get("base_sha"):
            raise Refused(f"{tid} has no task branch")
        current = gitops.current_branch(repo)
        if current != branch:
            raise Refused(f"HEAD must be on {branch} to accept (it is on {current or 'a detached HEAD'})")
        gitops.settle_stat_dirty(repo)
        dirty = gitops.dirty_entries(repo)
        if dirty:
            raise Refused("working tree is not clean: " + "; ".join(dirty[:10]))
        cmds = _verify_cmds(room, tid)
        _refuse_locked_changes(room, task, "accept")
        if gitops.has_diff(repo, task["base_sha"], branch):
            if cmds or _acceptance_cmds(room, tid):
                # the gate is on the head the manager reviewed, before any rebase
                evidence = passing_verification(room, task, gitops.rev(repo, branch))
                if evidence is None and not skip_gate_reason:
                    raise Refused(f"no passing verification of the current {branch} head. Review the diff, "
                                  f"run `verify {tid}`, then accept (or --skip-verify-gate \"<reason>\")")
                if evidence is None:
                    room.event("verify_gate_skipped", tid, task["rounds"], reason=skip_gate_reason)
        lines: list[str] = []
        if gitops.rev(repo, base) != task["base_sha"]:
            lines += _rebase_for_accept(room, task, base, branch, cmds, skip_gate_reason)
        if gitops.has_diff(repo, task["base_sha"], branch):
            gitops.switch(repo, base)
            result = gitops.squash_merge(repo, branch, message)
            if not result["ok"]:
                gitops.switch(repo, branch)
                raise Refused(f"the squash commit failed (a hook?). Nothing changed; HEAD is back on {branch}.\n"
                              + result["output"].strip())
            commit, note = result["sha"], f"squash commit {result['sha'][:7]}"
        else:
            gitops.switch(repo, base)
            commit, note = None, "no changes to merge"
        task["accepted_commit"] = commit
        if accepted_by:
            task["accepted_by"] = accepted_by
        if auto_accept_reasons:
            task["auto_accept_reasons"] = list(auto_accept_reasons)
        transition(task, "ACCEPTED", note)
        room.save_task(task)
        st = room.load_state()
        st["open_task"] = None
        room.save_state(st)
        event_data: dict = {"commit": commit}
        if accepted_by:
            event_data["accepted_by"] = accepted_by
        if auto_accept_reasons:
            event_data["reasons"] = list(auto_accept_reasons)
        room.event("task_accepted", tid, task["rounds"], **event_data)
    lines.append(f"{tid} accepted: {note} on {base}; branch {branch} kept. Nothing was pushed.")
    lines += queue.auto_dispatch(room)
    return lines


def _rebase_for_accept(room: Room, task: dict, base: str, branch: str, cmds: list[str],
                       skip_gate_reason: str | None) -> list[str]:
    """The base moved during the task: keep the reviewed head on a backup branch, rebase the task branch
    onto the new base, and verify the rebased head before the squash. Refuses on conflicts or a failure."""
    repo, tid = room.repo, task["id"]
    old_head, old_base, new_base = gitops.rev(repo, branch), task["base_sha"], gitops.rev(repo, base)
    backup = f"{branch}-pre-rebase-{old_head[:7]}"
    if not gitops.branch_exists(repo, backup):
        gitops.run(repo, "branch", backup, old_head)
    result = gitops.rebase(repo, base)
    if not result["ok"]:
        room.event("rebase_refused", tid, task["rounds"], conflicts=result["conflicts"], backup=backup)
        detail = (f"conflicts in: {', '.join(result['conflicts'])}" if result["conflicts"]
                  else result["output"].strip()[-600:])
        raise Refused(f"{base} moved since {tid} started and {branch} does not rebase cleanly onto it "
                      f"({detail}). Nothing changed: the rebase was aborted and {branch} is as it was. "
                      f"Rework the task on the new base, or integrate by hand")
    new_head = gitops.rev(repo, branch)
    task["base_sha"] = new_base
    task.setdefault("rebases", []).append({"ts": store.now_iso(), "from_base": old_base, "to_base": new_base,
                                           "old_head": old_head, "new_head": new_head, "backup": backup})
    room.save_task(task)
    room.event("rebased", tid, task["rounds"], from_base=old_base, to_base=new_base, old_head=old_head,
               new_head=new_head, backup=backup)
    lines = [f"{base} had moved: rebased {branch} onto {new_base[:7]} (reviewed head kept as {backup})"]
    if not (cmds or _acceptance_cmds(room, tid)) or not gitops.has_diff(repo, new_base, branch):
        return lines
    if skip_gate_reason:
        room.event("verify_gate_skipped", tid, task["rounds"], reason=skip_gate_reason, after="rebase")
        return lines + ["verification of the rebased head skipped (--skip-verify-gate)"]
    status, verify_lines = _verify_head(room, task, cmds, rebased_from=old_head)
    verify_lines.pop()
    if status != "PASSED":
        raise Refused("\n".join(lines + verify_lines + [
            f"the rebased head failed verification, so nothing was merged. {tid} stays AWAITING_REVIEW on the "
            f"rebased {branch}; the reviewed head is kept as {backup}"]))
    return lines + verify_lines


def reject(room: Room, tid: str, reason: str, stash: bool) -> list[str]:
    with locked(room, f"reject {tid}"):
        task = room.load_task(tid)
        if task["status"] not in ("AWAITING_REVIEW", "REWORK_READY"):
            raise Refused(f"{tid} is {task['status']}; reject needs AWAITING_REVIEW or REWORK_READY")
        repo, base = room.repo, room.config["project"]["base_branch"]
        lines = []
        gitops.settle_stat_dirty(repo)
        dirty = gitops.dirty_entries(repo)
        if dirty:
            if not stash:
                raise Refused("working tree is not clean (" + "; ".join(dirty[:10]) + "); "
                              "use --stash-leftovers to keep the leftovers in a git stash")
            gitops.stash_leftovers(repo, f"foreman {tid} leftovers")
            lines.append("leftovers saved with git stash")
        if gitops.current_branch(repo) != base:
            gitops.switch(repo, base)
        transition(task, "REJECTED", reason)
        room.save_task(task)
        st = room.load_state()
        st["open_task"] = None
        room.save_state(st)
        room.event("task_rejected", tid, task["rounds"], reason=reason)
    lines.append(f"{tid} rejected; branch {task.get('branch') or '-'} kept; HEAD on {base}.")
    lines += queue.auto_dispatch(room)
    return lines


def mark_merged(room: Room, tid: str, commit: str, reason: str) -> list[str]:
    sha = commit.strip()
    if not sha or "\n" in sha or "\r" in sha or "\x00" in sha:
        raise UsageError("mark-merged needs a valid --commit <sha>")
    why = reason.strip()
    if not why or "\n" in why or "\r" in why or "\x00" in why:
        raise UsageError("mark-merged needs a non-empty single-line --reason \"<why>\"")
    with locked(room, f"mark-merged {tid}"):
        task = room.load_task(tid)
        if task["status"] not in ("REJECTED", "AWAITING_REVIEW", "DRAFT"):
            raise Refused(f"{tid} is {task['status']}; mark-merged needs DRAFT, REJECTED or AWAITING_REVIEW")
        repo = room.repo
        if not repo.is_dir() or not gitops.is_repo(repo):
            raise ConfigError(f"repo is not a git repository: {repo}")
        base = room.config["project"]["base_branch"]
        if not gitops.branch_exists(repo, base):
            raise ConfigError(f"base branch {base} not found")
        if sha.startswith("-"):
            raise Refused(f"commit {sha} not found")
        try:
            commit_sha = gitops.rev(repo, sha)
        except gitops.GitError:
            raise Refused(f"commit {sha} not found") from None
        anc = gitops.run(repo, "merge-base", "--is-ancestor", commit_sha, f"refs/heads/{base}", check=False)
        if anc.returncode != 0:
            raise Refused(f"commit {commit_sha[:7]} is not an ancestor of {base}")
        task["merged_commit"] = commit_sha
        task["merged_reason"] = why
        transition(task, "MERGED_MANUALLY", f"commit {commit_sha[:7]}: {why}",
                   commit=commit_sha, reason=why)
        room.save_task(task)
        st = room.load_state()
        if st.get("open_task") == tid:
            st["open_task"] = None
            room.save_state(st)
        room.event("task_merged_manually", tid, task["rounds"], commit=commit_sha, reason=why)
    return [f"{tid} marked MERGED_MANUALLY (commit {commit_sha[:7]} on {base}): {why}"]


def stop(room: Room, reason: str) -> list[str]:
    running = room.load_state().get("running")
    if not running:
        raise Refused("no round is running")
    store.atomic_write_text(room.dir / STOP_MARKER, reason or "stop requested")
    room.event("stop_requested", running["task"], running["round"], reason=reason)
    lines = []
    pid, image = running.get("agent_pid"), running.get("agent_image")
    if pid and proc.is_alive(pid, image):
        proc.kill_tree(pid)
        for _ in range(50):
            if not proc.is_alive(pid, image):
                break
            time.sleep(0.1)
        lines.append(f"killed the agent process tree (pid {pid})")
    else:
        lines.append("the agent was not running")
    if proc.is_alive(running.get("dispatcher_pid"), running.get("dispatcher_image")):
        lines.append("the dispatcher is recording the round as INTERRUPTED (partial work gets a snapshot)")
        return lines
    with locked(room, "stop (recovery)"):
        if room.load_state().get("running"):
            recover(room, None)
    lines.append("the dispatcher was gone; the round was recovered as INTERRUPTED")
    return lines


def pause(room: Room, reason: str) -> list[str]:
    store.atomic_write_text(room.dir / "PAUSE", reason)
    room.event("paused", reason=reason)
    return ["room paused: no new dispatch until `unpause` (a running round is not affected; use `stop`)"]


def unpause(room: Room) -> list[str]:
    path = room.dir / "PAUSE"
    if not path.exists():
        return ["room was not paused"]
    path.unlink()
    room.event("unpaused")
    return ["room unpaused"]


def manual_verify(room: Room, tid: str, owner_edit: str | None = None) -> list[str]:
    why = ""
    if owner_edit is not None:
        why = owner_edit.strip()
        if not why or "\n" in why or "\r" in why:
            raise UsageError("--owner-edit needs a non-empty, single-line reason")
    with locked(room, f"verify {tid}"):
        task = room.load_task(tid)
        if task["rounds"] == 0:
            raise Refused(f"{tid} has not been dispatched yet")
        cmds = _verify_cmds(room, tid)
        if not cmds and not _acceptance_cmds(room, tid):
            raise Refused(f"{tid} has no verify commands")
        owner_line: str | None = None
        if owner_edit is not None:
            repo, branch = room.repo, task.get("branch")
            if not branch or not gitops.branch_exists(repo, branch):
                raise Refused(f"{tid} has no task branch")
            current = gitops.current_branch(repo)
            if current != branch:
                raise Refused(f"HEAD must be on {branch} to record an owner edit "
                              f"(it is on {current or 'a detached HEAD'})")
            operation = gitops.operation_in_progress(repo)
            if operation:
                raise Refused(f"a git {operation} is in progress in the repo")
            gitops.settle_stat_dirty(repo)
            if gitops.dirty_entries(repo):
                policy = room.config["policy"]
                blocked = checks.sensitive_files(gitops.changed_files(repo, "HEAD"), policy["sensitive_patterns"],
                                                 policy["sensitive_exceptions"])
                if blocked:
                    raise Refused("owner edit would commit sensitive files: " + ", ".join(blocked[:10]))
                res = gitops.commit_owner_edit(repo, f"owner edit: {why}")
                if not res["ok"]:
                    raise Refused("owner edit commit failed:\n" + res["output"].strip())
                if res["sha"]:
                    task.setdefault("owner_edits", []).append({
                        "commit": res["sha"],
                        "files": res["files"],
                        "why": why,
                    })
                    room.save_task(task)
                    room.event("owner_edit", tid, task["rounds"], commit=res["sha"], files=res["files"], why=why)
                    owner_line = f"owner edit committed {res['sha'][:7]} ({len(res['files'])} file(s)): {why}"
        _refuse_locked_changes(room, task, "verify")
        status, lines = _verify_head(room, task, cmds)
        if owner_line:
            lines.insert(0, owner_line)
    if lines[-1] == "ok-clean":
        lines[-1] = f"next: accept {tid} -m \"<message>\""
    else:
        lines.pop()
    return lines


def _verify_head(room: Room, task: dict, cmds: list[str], rebased_from: str | None = None) -> tuple[str, list[str]]:
    """Run the verify commands on the current tree (caller holds the lock) and record verify-manual-<k>.
    Returns the status and printable lines; the last line is "ok-clean" or "" for the caller."""
    tid, n = task["id"], task["rounds"]
    rdir = room.round_dir(tid, n)
    k = 1 + len(list(rdir.glob("verify-manual-*.json")))
    gitops.settle_stat_dirty(room.repo)
    head, clean = gitops.rev(room.repo), not gitops.dirty_entries(room.repo)
    acceptance = _acceptance_cmds(room, tid)
    acc_results = verify.run_room(acceptance, room.repo, room.config["verify"]["timeout_minutes"], rdir,
                                  prefix=f"verify-manual-{k}-acceptance",
                                  rerun_failed=room.config["verify"]["rerun_failed"]) if acceptance else []
    results = verify.run_room(cmds, room.repo, room.config["verify"]["timeout_minutes"], rdir,
                              prefix=f"verify-manual-{k}", rerun_failed=room.config["verify"]["rerun_failed"])
    acc_ok = all(r["room_exit_code"] == 0 and not r["timed_out"] for r in acc_results)
    ok = acc_ok and all(r["room_exit_code"] == 0 and not r["timed_out"] for r in results)
    status = "PASSED" if ok else "FAILED"
    notices = verify.slower_notices(room, results, exclude_tid=tid)
    warnings: list[str] = []
    red_result: dict | None = None
    if status == "PASSED" and room.config["verify"]["red_check"]:
        base_sha = task.get("base_sha")
        if base_sha:
            try:
                test_files = [f["path"] for f in review.diff_files(room.repo, base_sha, head)
                              if f["test"] and f["status"] != "D"]
            except gitops.GitError as exc:
                red_result = {"status": "error", "passed_commands": [], "duration_s": 0.0, "reason": str(exc)}
            else:
                red_result = redcheck.run(
                    room.repo, base_sha, head, test_files, cmds,
                    room.config["verify"]["timeout_minutes"] * 60,
                )
        else:
            red_result = redcheck.run(
                room.repo, "", head, [], cmds, room.config["verify"]["timeout_minutes"] * 60,
            )
        if red_result.get("status") == "not_caught":
            warnings.append("TESTS_PASS_WITHOUT_CHANGE")
    record = {"ts": store.now_iso(), "head": head, "tree_clean": clean, "status": status, "commands": results,
              **verify.failure_summary(results)}
    if acceptance:
        record["acceptance"] = {"status": "PASSED" if acc_ok else "FAILED", "commands": acc_results,
                                **verify.failure_summary(acc_results)}
    if red_result is not None:
        record["red_check"] = red_result
    if warnings:
        record["warnings"] = warnings
    if notices:
        record["notices"] = notices
    if rebased_from:
        record["rebased_from"] = rebased_from
    store.write_json(rdir / f"verify-manual-{k}.json", record)
    room.event("manual_verify", tid, n, status=status, head=head, tree_clean=clean,
               **({"rebased_from": rebased_from} if rebased_from else {}),
               **({"red_check": red_result["status"]} if red_result else {}))
    run = store.read_json(rdir / "run.json", default=None)
    if isinstance(run, dict) and run.get("run_status") != "ROOM_ERROR":
        run_changed = False
        run_warnings = list(run.get("warnings") or [])
        if red_result is not None:
            if red_result.get("status") == "not_caught":
                if "TESTS_PASS_WITHOUT_CHANGE" not in run_warnings:
                    run_warnings.append("TESTS_PASS_WITHOUT_CHANGE")
                    run_changed = True
            elif "TESTS_PASS_WITHOUT_CHANGE" in run_warnings:
                run_warnings.remove("TESTS_PASS_WITHOUT_CHANGE")
                run_changed = True
        run_notices = list(run.get("notices") or [])
        for notice in notices:
            if notice not in run_notices:
                run_notices.append(notice)
                run_changed = True
        if run_changed:
            run["warnings"] = run_warnings
            run["notices"] = run_notices
            if run_warnings:
                run["verdict_hint"] = "NEEDS_ATTENTION"
            elif (run.get("run_status") == "COMPLETED" and run.get("result_status") == "VALID"
                  and run.get("agent_status") == "DONE"
                  and (run.get("git") or {}).get("snapshot") in ("COMMITTED", "NO_CHANGES")
                  and (run.get("verify") or {}).get("status") in ("PASSED", "AWAITING_ROOM_RUN")):
                run["verdict_hint"] = "READY_FOR_REVIEW"
            store.write_json(rdir / "run.json", run)
        review.write(room, tid, n, run, record)
    what = "verify of the rebased head" if rebased_from else "manual verify"
    lines = [f"{tid} {what} #{k}: {status}" + ("" if clean else " (tree was dirty: does not count for accept)")]
    def _row(r: dict) -> str:
        return (f"  [{render.verify_tag(r)}] {r['command']}"
                f" (exit {r['room_exit_code']}, {r['duration_s']}s, log {r['log']})"
                + (f" - {r['failure_evidence']}" if r.get("failure_evidence") and r.get("failure_class") != "flaky" else ""))

    if acc_results:
        lines.append(f"  acceptance: {'PASSED' if acc_ok else 'FAILED'}")
        lines += ["  " + _row(r) for r in acc_results]
        lines.append("  verify:")
    lines += [_row(r) for r in results]
    if red_result is not None:
        lines.append(f"  red check: {red_result['status']} ({red_result['duration_s']}s)"
                     + (f" - {red_result['reason']}" if red_result.get("reason") else ""))
    for w in warnings:
        lines.append(f"  warning: {w}")
    for notice in notices:
        lines.append(f"  notice: {notice}")
    lines.append("ok-clean" if ok and clean else "")
    return status, lines


def _norm_rel(path: str) -> str:
    norm = str(path).strip().replace("\\", "/")
    while norm.startswith("./"):
        norm = norm[2:]
    return norm.lower()


def _stash_owner_changes(room: Room, tid: str, n: int, parsed: dict | None) -> tuple[dict | None, str | None, str | None]:
    """Stash working-tree changes the executor's stream does not show it writing (the owner's own edits), so
    the recovery snapshot holds only the executor's work. Without a stream everything is stashed.
    Returns (run.json owner_changes, notice, warning)."""
    repo = room.repo
    try:
        gitops.settle_stat_dirty(repo)
        dirty = gitops.dirty_entries(repo)
    except gitops.GitError:
        return None, None, None
    paths = [entry[3:].replace("\\", "/") for entry in dirty if len(entry) > 3]
    if not paths:
        return None, None, None
    available = parsed is not None
    written = {_norm_rel(p) for p in (parsed or {}).get("files_written") or []}
    owner = [p for p in paths if not available or _norm_rel(p) not in written]
    if not owner:
        return None, None, None
    message = f"{tid} recovery owner changes"
    try:
        gitops.run(repo, "stash", "push", "-u", "-m", message, "--", *owner)
        ref = gitops.run(repo, "rev-parse", "--verify", "-q", "refs/stash", check=False).stdout.strip() or None
    except gitops.GitError as exc:
        room.event("owner_changes_stash_failed", tid, n, error=str(exc)[:300])
        return None, None, "OWNER_CHANGES_STASH_FAILED"
    shown = ", ".join(owner[:10]) + (" ..." if len(owner) > 10 else "")
    notice = (f"OWNER_CHANGES_STASHED ({shown})" if available
              else f"OWNER_CHANGES_STASHED (the executor's stream is unavailable, so everything was stashed: {shown})")
    room.event("owner_changes_stashed", tid, n, stash_ref=ref, files=owner, stream_available=available)
    return {"stash_ref": ref, "files": owner, "stream_available": available, "message": message}, notice, None


def recover(room: Room, holder: dict | None) -> None:
    """Called when the lock holder is gone. Records a running round as INTERRUPTED and snapshots it."""
    st = room.load_state()
    running = st.get("running")
    if not running:
        room.event("stale_lock_removed", holder=holder)
        return
    if proc.is_alive(running.get("agent_pid"), running.get("agent_image")):
        raise Refused(f"the dispatcher is gone but its agent (pid {running['agent_pid']}) is still running; "
                      "run `stop` first")
    tid, n = running["task"], running["round"]
    task = room.load_task(tid)
    try:
        meta, _ = room.task_meta(tid)
    except Exception:  # an unreadable task.md must not block recovery
        meta = {"title": task.get("title", tid)}
    rdir = room.round_dir(tid, n)
    rdir.mkdir(parents=True, exist_ok=True)
    head_before = running.get("head_before") or gitops.rev(room.repo)
    stream = rdir / "agy-stdout.jsonl"
    parsed = None
    if stream.exists():
        try:
            parsed = agent.parse_stream(stream.read_bytes().decode("utf-8", "replace"), room.repo)
        except (OSError, ValueError):
            parsed = None
    owner_changes, owner_notice, owner_warning = _stash_owner_changes(room, tid, n, parsed)
    git_part = rounds.capture(room, task, n, head_before, meta.get("allowed_paths") or [],
                              meta.get("title", tid), "INTERRUPTED")
    activity, conversation, usage = {}, None, None
    if parsed is not None:
        conversation = parsed["conversation_id"]
        usage = render.normalize_usage((parsed.get("result") or {}).get("usage"))
        activity = {"commands": parsed["commands"], "files_written": parsed["files_written"],
                    "refused": parsed["refused"], "aborted_on": parsed["aborted_on"]}
    run = {
        "schema": 1, "task_id": tid, "round": n, "room_version": __version__, "title": meta.get("title"),
        "base_branch": room.config["project"]["base_branch"], "run_status": "INTERRUPTED",
        "recovered": True, "recovered_at": store.now_iso(), "lock_holder": holder,
        "result_status": "MISSING", "agent_status": None,
        "usage": usage,
        "agent": {"exit_code": None, "conversation_id": conversation, "usage": usage},
        "activity": activity, "git": git_part["git"], "checks": git_part["checks"],
        "verify": {"status": "NOT_RUN", "source": None, "commands": []},
        "warnings": git_part["warnings"] + ["RECOVERED"] + ([owner_warning] if owner_warning else []),
        "notices": [owner_notice] if owner_notice else [], "owner_changes": owner_changes,
        "verdict_hint": "NEEDS_ATTENTION",
    }
    store.write_json(rdir / "run.json", run)
    if conversation:
        task["last_conversation_id"] = conversation  # lets `rework --continue` resume this conversation
    if task["status"] == "RUNNING":
        transition(task, "AWAITING_REVIEW", f"round {n}: recovered after the dispatcher died")
    room.save_task(task)
    st = room.load_state()
    st["running"] = None
    room.save_state(st)
    with contextlib.suppress(FileNotFoundError):
        (room.dir / STOP_MARKER).unlink()
    room.event("recovered_interrupted", tid, n, holder=holder)
