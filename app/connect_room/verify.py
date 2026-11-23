"""Verification evidence: what the agent really ran (from the stream) and what room.py runs itself."""
from __future__ import annotations

from pathlib import Path

from . import classify, proc


def _read_log(path: Path) -> str:
    try:
        return path.read_bytes().decode("utf-8", "replace")
    except OSError:
        return ""


def run_room(cmds: list[str], repo: Path, timeout_minutes: float, round_dir: Path,
             prefix: str = "verify", rerun_failed: int = 0) -> list[dict]:
    """Run each command and classify any failure. A code-class failure is run again up to rerun_failed
    times, unchanged; a later pass makes it "flaky" (room_exit_code is then the passing run's)."""
    results = []
    for i, cmd in enumerate(cmds, 1):
        log = round_dir / f"{prefix}-{i}.log"
        r = proc.run_logged(cmd, repo, timeout_minutes * 60, log, shell=True)
        verdict = classify.classify(r["exit_code"], r["timed_out"], _read_log(log))
        row = {"command": cmd, "room_exit_code": r["exit_code"], "timed_out": r["timed_out"],
               "duration_s": r["duration_s"], "log": log.name, "failure_class": verdict["class"],
               "failure_evidence": verdict["evidence"]}
        for k in range(1, rerun_failed + 1):
            if row["failure_class"] != "code":
                break
            again = round_dir / f"{prefix}-{i}-rerun-{k}.log"
            rr = proc.run_logged(cmd, repo, timeout_minutes * 60, again, shell=True)
            row.setdefault("reruns", []).append({"exit_code": rr["exit_code"], "timed_out": rr["timed_out"],
                                                 "duration_s": rr["duration_s"], "log": again.name})
            if rr["exit_code"] == 0 and not rr["timed_out"]:
                row.update({"first_exit_code": row["room_exit_code"], "room_exit_code": 0,
                            "failure_class": "flaky"})
        results.append(row)
    return results


def failure_summary(rows: list[dict]) -> dict:
    """Counts per failure class and the dominant class (environment > timeout > code > flaky)."""
    classes = [r.get("failure_class") for r in rows]
    counts: dict[str, int] = {}
    for c in classes:
        if c:
            counts[c] = counts.get(c, 0) + 1
    return {"failure_class": classify.dominant(classes), "failure_classes": counts}


def agent_evidence(cmds: list[str], parsed: dict) -> dict[str, int | None]:
    """Exit code of each verify command's last run after the agent's last file edit (None = no evidence)."""
    after = parsed["last_write_step"]
    evidence: dict[str, int | None] = {}
    for cmd in cmds:
        runs = [c for c in parsed["commands"]
                if c["command"].strip() == cmd.strip() and c["step"] > after and c["state"] == "DONE"]
        evidence[cmd] = runs[-1]["exit_code"] if runs else None
    return evidence


def combine(cmds: list[str], evidence: dict, room_results: list[dict], eligible: bool,
            room_run: str = "after_round") -> dict:
    """Verification status. With room_run "after_review" the room run waits for Claude's diff review
    (status AWAITING_ROOM_RUN); `verify T` then records it and `accept` requires it."""
    if not cmds:
        return {"status": "SKIPPED", "source": None, "commands": []}
    by_room = {r["command"]: r for r in room_results}
    rows = []
    for cmd in cmds:
        row = {"command": cmd, "agent_exit_code": evidence.get(cmd)}
        row.update({k: v for k, v in by_room.get(cmd, {}).items() if k != "command"})
        rows.append(row)
    if not eligible:
        return {"status": "NOT_RUN", "source": None, "commands": rows}
    if room_results:
        ok = all(r.get("room_exit_code") == 0 and not r.get("timed_out") for r in rows)
        return {"status": "PASSED" if ok else "FAILED", "source": "room", "commands": rows,
                **failure_summary(rows)}
    if room_run == "after_review":
        return {"status": "AWAITING_ROOM_RUN", "source": None, "commands": rows}
    codes = [r["agent_exit_code"] for r in rows]
    if any(c not in (0, None) for c in codes):
        status = "FAILED"
    elif all(c == 0 for c in codes):
        status = "PASSED"
    else:
        status = "NOT_RUN"
    return {"status": status, "source": "agent-sandbox", "commands": rows}


def claim_mismatches(claims: list[dict], commands: list[dict]) -> list[str]:
    """Commands Gemini says passed but the activity log does not show passing."""
    seen: dict[str, list[dict]] = {}
    for c in commands:
        seen.setdefault(c["command"].strip(), []).append(c)
    out = []
    for claim in claims:
        if not isinstance(claim, dict) or claim.get("outcome") != "passed":
            continue
        cmd = str(claim.get("command", "")).strip().strip("`").strip()
        runs = seen.get(cmd, [])
        if not runs:
            out.append(f"{cmd}: claimed passed, but it is not in the activity log")
        elif runs[-1].get("state") != "DONE" or runs[-1].get("exit_code") != 0:
            out.append(f"{cmd}: claimed passed, activity shows {runs[-1].get('state')} "
                       f"exit {runs[-1].get('exit_code')}")
    return out
