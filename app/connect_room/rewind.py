"""Rewind a task branch back to an earlier round's snapshot and open the next round."""
from __future__ import annotations

from datetime import datetime
from pathlib import Path

from . import gitops, lifecycle, store
from .errors import Refused, UsageError
from .state import Room, transition


def rewind_feedback(target_round: int, target_sha: str, backup_ref: str) -> str:
    """Initial feedback.md for a round opened by rewind, naming the target round."""
    return (
        "## Manager notes\n\n"
        f"Returned to round {target_round} (`{target_sha[:7]}`). "
        f"The previous branch tip was saved at `{backup_ref}`.\n"
    )


def _unique_backup_ref(repo: Path, tid: str) -> str:
    """Build a unique, tag-free backup ref under refs/foreman/rewind/<T>/<time>."""
    stamp = datetime.now().astimezone().strftime("%Y%m%d-%H%M%S")
    base = f"refs/foreman/rewind/{tid}/{stamp}"
    if not gitops.ref_exists(repo, base):
        return base
    idx = 1
    while True:
        cand = f"{base}-{idx}"
        if not gitops.ref_exists(repo, cand):
            return cand
        idx += 1


def rewind(room: Room, tid: str, target_round: int, override_reason: str | None = None) -> list[str]:
    """Move task `tid`'s branch back to round `target_round`'s snapshot commit after saving the old tip."""
    if not isinstance(target_round, int) or isinstance(target_round, bool) or target_round < 1:
        raise UsageError("--round must be a positive integer")
    with lifecycle.locked(room, f"rewind {tid}"):
        st = room.load_state()
        running = st.get("running")
        if running:
            raise Refused(
                f"cannot rewind while {running.get('task')} round {running.get('round')} is running"
            )
        task = room.load_task(tid)
        if task["status"] not in ("AWAITING_REVIEW", "REWORK_READY") or st.get("open_task") not in (None, tid):
            raise Refused(
                f"{tid} is {task['status']}; rewind requires an open task with no round running"
            )
        if target_round > task["rounds"]:
            raise Refused(f"{tid} only has {task['rounds']} round(s)")

        target_rdir = room.round_dir(tid, target_round)
        run = store.read_json(target_rdir / "run.json", default=None)
        if not isinstance(run, dict) or run.get("run_status") == "ROOM_ERROR":
            raise Refused(f"round {target_round} of {tid} has no snapshot record to rewind to")
        git_info = run.get("git") if isinstance(run.get("git"), dict) else {}
        raw_sha = git_info.get("snapshot_sha") or git_info.get("head_before")
        if not raw_sha:
            raise Refused(f"round {target_round} of {tid} recorded no commit to rewind to")

        repo = room.repo
        try:
            target_sha = gitops.rev(repo, str(raw_sha))
        except gitops.GitError as exc:
            raise Refused(f"round {target_round} commit {raw_sha} could not be resolved: {exc}") from None

        meta, _ = room.task_meta(tid)
        max_rounds = meta.get("max_rounds", room.config["policy"]["max_rounds"])
        nxt = task["rounds"] + 1
        if nxt > max_rounds:
            if not override_reason:
                raise Refused(
                    f"{tid} has used {task['rounds']} of {max_rounds} rounds; "
                    "escalate, take it over, or use --override-cap \"<reason>\""
                )
            task["round_cap_override"] = nxt
            room.event("cap_override", tid, nxt, reason=override_reason)

        branch = task.get("branch")
        if not branch or not gitops.branch_exists(repo, branch):
            raise Refused(f"{tid} has no task branch")
        gitops.settle_stat_dirty(repo)
        dirty = gitops.dirty_entries(repo)
        if dirty:
            raise Refused("working tree is not clean: " + "; ".join(dirty[:10]))
        operation = gitops.operation_in_progress(repo)
        if operation:
            raise Refused(f"a git {operation} is in progress in the repo")

        old_tip = gitops.rev(repo, branch)
        backup_ref = _unique_backup_ref(repo, tid)
        gitops.save_ref(repo, backup_ref, old_tip)
        gitops.move_branch(repo, branch, target_sha)

        rdir = room.round_dir(tid, nxt)
        rdir.mkdir(parents=True, exist_ok=True)
        feedback = rdir / "feedback.md"
        store.atomic_write_text(feedback, rewind_feedback(target_round, target_sha, backup_ref))

        from_round = task["rounds"]
        task["continuation"] = None
        task["last_conversation_id"] = (run.get("agent") or {}).get("conversation_id")
        task.setdefault("rewinds", []).append({
            "ts": store.now_iso(),
            "from_round": from_round,
            "to_round": target_round,
            "from_sha": old_tip,
            "to_sha": target_sha,
            "backup_ref": backup_ref,
        })
        note = (
            f"rewound to round {target_round} ({target_sha[:7]}); round {nxt} prepared"
            + (f" (cap override: {override_reason})" if override_reason else "")
        )
        transition(task, "REWORK_READY", note)
        room.save_task(task)
        room.event(
            "rewound",
            tid,
            target_round,
            to_round=target_round,
            from_round=from_round,
            to_sha=target_sha,
            from_sha=old_tip,
            backup_ref=backup_ref,
            next_round=nxt,
            reason=f"rewound to round {target_round}",
        )

    return [
        f"{tid} rewound to round {target_round} ({target_sha[:7]}); previous tip saved as {backup_ref}",
        f"{tid} is ready for rework round {nxt}: {feedback}, then run: dispatch {tid}",
    ]
