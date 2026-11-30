"""Opt-in automatic accept when a round is completely clean and room verification passes."""
from __future__ import annotations

from pathlib import Path
from typing import Any

from . import config, gitops, lifecycle, redcheck, review, store
from .errors import Refused, RoomError
from .state import Room


def _latest_manual_record(rdir: Path) -> dict | None:
    manual = sorted(
        rdir.glob("verify-manual-*.json"),
        key=lambda p: int(p.stem.rsplit("-", 1)[-1]) if p.stem.rsplit("-", 1)[-1].isdigit() else -1,
    )
    for path in reversed(manual):
        rec = store.read_json(path, default=None)
        if isinstance(rec, dict):
            return rec
    return None


def _matching_clean_manual(rdir: Path, head: str) -> dict | None:
    manual = sorted(
        rdir.glob("verify-manual-*.json"),
        key=lambda p: int(p.stem.rsplit("-", 1)[-1]) if p.stem.rsplit("-", 1)[-1].isdigit() else -1,
    )
    for path in reversed(manual):
        rec = store.read_json(path, default=None)
        if isinstance(rec, dict) and rec.get("head") == head and rec.get("tree_clean"):
            return rec
    return None


def _run_red_check(room: Room, task: dict, head: str, cmds: list[str]) -> dict:
    base_sha = task.get("base_sha")
    timeout_s = room.config["verify"]["timeout_minutes"] * 60
    if base_sha:
        try:
            test_files = [
                f["path"] for f in review.diff_files(room.repo, base_sha, head)
                if f["test"] and f["status"] != "D"
            ]
        except gitops.GitError as exc:
            return {"status": "error", "passed_commands": [], "duration_s": 0.0, "reason": str(exc)}
        return redcheck.run(room.repo, base_sha, head, test_files, cmds, timeout_s)
    return redcheck.run(room.repo, "", head, [], cmds, timeout_s)


def _check_verify_findings(record: dict | None, blocked: list[str]) -> None:
    if not isinstance(record, dict):
        return
    if (record.get("failure_classes") or {}).get("flaky") or any(
        isinstance(c, dict) and c.get("failure_class") == "flaky" for c in (record.get("commands") or [])
    ):
        if "warning: FLAKY_VERIFY" not in blocked:
            blocked.append("warning: FLAKY_VERIFY")
    for w in record.get("warnings") or []:
        if not isinstance(w, str) or not w:
            continue
        msg = "red-check finding: TESTS_PASS_WITHOUT_CHANGE" if w == "TESTS_PASS_WITHOUT_CHANGE" else f"warning: {w}"
        if msg not in blocked:
            blocked.append(msg)
    rc = record.get("red_check")
    if isinstance(rc, dict):
        if rc.get("status") == "not_caught" and "red-check finding: TESTS_PASS_WITHOUT_CHANGE" not in blocked:
            blocked.append("red-check finding: TESTS_PASS_WITHOUT_CHANGE")
        elif rc.get("status") == "error":
            msg = f"red-check error: {rc.get('reason') or 'error'}"
            if msg not in blocked:
                blocked.append(msg)


def _check_acceptance(record: dict | None, meta: dict, blocked: list[str]) -> None:
    """Auto-accept needs the task's acceptance commands to have passed in the verify record it relies on."""
    if not config.acceptance_commands(meta):
        return
    status = ((record or {}).get("acceptance") or {}).get("status")
    if status != "PASSED":
        msg = f"acceptance commands {status or 'did not run'} (they must pass)"
        if msg not in blocked:
            blocked.append(msg)


def evaluate_preconditions(room: Room, tid: str, run: dict, meta: dict) -> tuple[list[str], list[str]]:
    """Evaluate all non-verify conditions for auto-accept. Returns (passed_reasons, blocked_by)."""
    passed: list[str] = []
    blocked: list[str] = []

    setting_on = bool(room.config.get("policy", {}).get("auto_accept"))
    if setting_on:
        passed.append("policy.auto_accept is enabled")
    else:
        blocked.append("policy.auto_accept is false (disabled)")

    if meta.get("auto_accept") is False:
        blocked.append("task.md sets auto_accept = false")
    else:
        passed.append("task.md allows auto_accept")

    run_status = run.get("run_status")
    result_status = run.get("result_status")
    agent_status = run.get("agent_status")
    if run_status != "COMPLETED":
        blocked.append(f"run_status is {run_status or 'UNKNOWN'} (expected COMPLETED)")
    if result_status != "VALID":
        blocked.append(f"result_status is {result_status or 'MISSING'} (expected VALID)")
    if agent_status != "DONE":
        blocked.append(f"agent_status is {agent_status or 'NONE'} (expected DONE)")
    if run_status == "COMPLETED" and result_status == "VALID" and agent_status == "DONE":
        passed.append("round COMPLETED with result VALID and agent status DONE")

    snapshot = (run.get("git") or {}).get("snapshot")
    if snapshot not in ("COMMITTED", "NO_CHANGES"):
        blocked.append(f"git snapshot is {snapshot or 'NONE'}")

    verdict = run.get("verdict_hint")
    if verdict == "READY_FOR_REVIEW":
        passed.append("verdict is READY_FOR_REVIEW")
    else:
        blocked.append(f"verdict_hint is {verdict or 'NONE'} (expected READY_FOR_REVIEW)")

    warnings = [w for w in (run.get("warnings") or []) if isinstance(w, str) and w]
    warning_codes = {w.split(" ", 1)[0] for w in warnings}
    for w in warnings:
        if w.startswith("CANARY_TOUCHED"):
            blocked.append(f"canary finding: {w}")
        elif w == "TESTS_PASS_WITHOUT_CHANGE":
            blocked.append("red-check finding: TESTS_PASS_WITHOUT_CHANGE")
        else:
            blocked.append(f"warning: {w}")

    for g in run.get("guards") or []:
        if not isinstance(g, dict) or not g.get("guard"):
            continue
        gname = str(g["guard"])
        if gname not in warning_codes:
            msg = f"guard finding: {gname}"
            if msg not in blocked:
                blocked.append(msg)

    _check_verify_findings(run.get("verify"), blocked)
    if not any(
        b.startswith(("warning:", "guard finding:", "canary finding:", "red-check"))
        for b in blocked
    ):
        passed.append("zero warnings, guard, canary, or red-check findings")

    risk = review.compute_risk(room, run)
    run["risk"] = risk
    if risk["level"] == "LOW":
        passed.append("risk is LOW")
    else:
        blocked.append(f"risk is {risk['level']} (auto-accept needs LOW): " + "; ".join(risk["reasons"]))

    cmds = lifecycle._verify_cmds(room, tid)
    if not cmds and not config.acceptance_commands(meta) and "warning: VERIFY_SKIPPED" not in blocked:
        blocked.append("no verify commands configured")

    return passed, blocked


def _record_decision(
    room: Room,
    tid: str,
    round_no: int,
    run: dict,
    enabled: bool,
    accepted: bool,
    reasons: list[str],
    blocked: list[str],
    message: str | None = None,
    manual: dict | None = None,
) -> None:
    record: dict[str, Any] = {
        "enabled": enabled,
        "accepted": accepted,
        "accepted_by": "autoaccept" if accepted else None,
        "reasons": list(reasons),
        "blocked_by": list(blocked),
    }
    if message:
        record["message"] = message
    run["auto_accept"] = record
    review.write(room, tid, round_no, run, manual)  # also refreshes run["risk"]
    store.write_json(room.round_dir(tid, round_no) / "run.json", run)


def after_round(room: Room, tid: str, round_no: int) -> list[str]:
    """Evaluate auto-accept after a recorded round. Accepts and triggers queue if all checks pass."""
    rdir = room.round_dir(tid, round_no)
    run = store.read_json(rdir / "run.json", default=None)
    if not isinstance(run, dict):
        return []
    task = room.load_task(tid)
    try:
        meta, _ = room.task_meta(tid)
    except (RoomError, OSError, ValueError):
        meta = {"title": task.get("title") or tid}

    setting_on = bool(room.config.get("policy", {}).get("auto_accept"))
    passed, blocked = evaluate_preconditions(room, tid, run, meta)
    manual_rec = _latest_manual_record(rdir)
    if blocked:
        _record_decision(room, tid, round_no, run, setting_on, False, passed, blocked, manual=manual_rec)
        return []

    branch = task.get("branch")
    if not branch or not task.get("base_sha") or not gitops.branch_exists(room.repo, branch):
        blocked.append("task has no branch to merge")
        _record_decision(room, tid, round_no, run, True, False, passed, blocked, manual=manual_rec)
        return []

    current_head = gitops.rev(room.repo, branch)
    cmds = lifecycle._verify_cmds(room, tid)
    run_verify = run.get("verify") if isinstance(run.get("verify"), dict) else {}
    room_passed_in_run = (
        run_verify.get("status") == "PASSED"
        and run_verify.get("source") == "room"
        and run_verify.get("head") == current_head
    )
    clean_manual = _matching_clean_manual(rdir, current_head)
    room_passed_manual = clean_manual is not None and clean_manual.get("status") == "PASSED"

    if room_passed_manual:
        manual_rec = clean_manual
        _check_verify_findings(manual_rec, blocked)
        _check_acceptance(manual_rec, meta, blocked)
        if not blocked and room.config["verify"]["red_check"] and manual_rec.get("red_check") is None:
            rc = _run_red_check(room, task, current_head, cmds)
            manual_rec["red_check"] = rc
            if rc.get("status") == "not_caught":
                run.setdefault("warnings", [])
                if "TESTS_PASS_WITHOUT_CHANGE" not in run["warnings"]:
                    run["warnings"].append("TESTS_PASS_WITHOUT_CHANGE")
                run["verdict_hint"] = "NEEDS_ATTENTION"
                blocked.append("red-check finding: TESTS_PASS_WITHOUT_CHANGE")
            elif rc.get("status") == "error":
                blocked.append(f"red-check error: {rc.get('reason') or 'error'}")
    elif room_passed_in_run:
        _check_verify_findings(run_verify, blocked)
        _check_acceptance(run_verify, meta, blocked)
        if not blocked and room.config["verify"]["red_check"] and run_verify.get("red_check") is None:
            rc = _run_red_check(room, task, current_head, cmds)
            run.setdefault("verify", {})["red_check"] = rc
            if rc.get("status") == "not_caught":
                run.setdefault("warnings", [])
                if "TESTS_PASS_WITHOUT_CHANGE" not in run["warnings"]:
                    run["warnings"].append("TESTS_PASS_WITHOUT_CHANGE")
                run["verdict_hint"] = "NEEDS_ATTENTION"
                blocked.append("red-check finding: TESTS_PASS_WITHOUT_CHANGE")
            elif rc.get("status") == "error":
                blocked.append(f"red-check error: {rc.get('reason') or 'error'}")
    else:
        # room_run did not run host verification on this head (e.g. after_review or never): run it now.
        with lifecycle.locked(room, f"verify {tid}"):
            task_now = room.load_task(tid)
            verify_status, _ = lifecycle._verify_head(room, task_now, cmds)
        run = store.read_json(rdir / "run.json", default=run) or run
        manual_rec = _latest_manual_record(rdir)
        if verify_status != "PASSED":
            blocked.append(f"room verify {verify_status} on current head")
            if run.get("verdict_hint") == "READY_FOR_REVIEW":
                run["verdict_hint"] = "NEEDS_ATTENTION"
        if manual_rec and not manual_rec.get("tree_clean"):
            blocked.append("working tree was dirty during verify")
        _check_verify_findings(manual_rec, blocked)
        _check_acceptance(manual_rec, meta, blocked)
        for w in run.get("warnings") or []:
            if not isinstance(w, str) or not w:
                continue
            msg = "red-check finding: TESTS_PASS_WITHOUT_CHANGE" if w == "TESTS_PASS_WITHOUT_CHANGE" else f"warning: {w}"
            if msg not in blocked:
                blocked.append(msg)
        if "warning: FLAKY_VERIFY" in blocked:
            run.setdefault("warnings", [])
            if "FLAKY_VERIFY" not in run["warnings"]:
                run["warnings"].append("FLAKY_VERIFY")
            run["verdict_hint"] = "NEEDS_ATTENTION"

    if blocked:
        _record_decision(room, tid, round_no, run, True, False, passed, blocked, manual=manual_rec)
        return []

    passed.append("room verify PASSED on current head")
    title = str(meta.get("title") or task.get("title") or tid).strip() or tid
    message = f"autoaccept: {title}"
    _record_decision(room, tid, round_no, run, True, True, passed, [], message=message, manual=manual_rec)

    try:
        accept_lines = lifecycle.accept(
            room,
            tid,
            message,
            accepted_by="autoaccept",
            auto_accept_reasons=passed,
        )
    except Refused as exc:
        blocked.append(f"accept refused: {exc}")
        _record_decision(room, tid, round_no, run, True, False, passed, blocked, manual=manual_rec)
        return []

    return accept_lines
